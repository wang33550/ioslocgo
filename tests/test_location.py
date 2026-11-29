"""定位下发与 GPX 轨迹解析/播放单元测试（mock DVT 通道）。"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ioslocgo import location
from ioslocgo.coords import gcj02_to_wgs84
from ioslocgo.location import (
    clear_location,
    hold_location,
    load_gpx_points,
    mount_ddi,
    play_gpx,
    set_location_once,
)
from ioslocgo.tunnel import RsdAddress, TunnelError


class _FakeLocationSimulation:
    def __init__(self, wait_disconnected=None) -> None:
        self.calls: list[tuple[str, tuple]] = []
        if wait_disconnected is not None:
            self._wait_disconnected = wait_disconnected

    async def set(self, lat: float, lng: float) -> None:
        self.calls.append(("set", (lat, lng)))

    async def clear(self) -> None:
        self.calls.append(("clear", ()))


def _patch_location_service(
    monkeypatch: pytest.MonkeyPatch, wait_disconnected=None
):
    sim = _FakeLocationSimulation(wait_disconnected=wait_disconnected)
    seen_args: list[tuple[RsdAddress | None, str | None]] = []

    @contextlib.asynccontextmanager
    async def fake_service(rsd: RsdAddress | None, serial: str | None = None):
        seen_args.append((rsd, serial))
        yield sim

    monkeypatch.setattr(location, "_location_service", fake_service)
    return sim, seen_args


class TestHoldAndClear:
    def test_hold_calls_on_ready_after_set_and_clears_on_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sim, seen_args = _patch_location_service(monkeypatch)
        stop = asyncio.Event()
        events: list[str] = []

        def on_ready() -> None:
            assert len(sim.calls) == 1
            events.append("ready")
            stop.set()

        asyncio.run(
            hold_location(
                None,
                30.25,
                120.15,
                stop=stop,
                serial="UDID-1",
                on_ready=on_ready,
            )
        )
        assert seen_args == [(None, "UDID-1")]
        assert sim.calls == [("set", (30.25, 120.15)), ("clear", ())]
        assert events == ["ready"]

    def test_hold_raises_tunnel_error_on_disconnect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        disc_event = asyncio.Event()

        async def wait_disc() -> None:
            await disc_event.wait()

        sim, _ = _patch_location_service(monkeypatch, wait_disconnected=wait_disc)

        async def runner() -> None:
            stop = asyncio.Event()
            with pytest.raises(TunnelError, match="断开"):
                await hold_location(
                    None,
                    30.25,
                    120.15,
                    stop=stop,
                    on_ready=disc_event.set,
                )

        asyncio.run(runner())
        assert sim.calls == [("set", (30.25, 120.15))]

    def test_set_once_and_clear(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sim, seen_args = _patch_location_service(monkeypatch)
        rsd = RsdAddress("fd00::1", 61051)
        asyncio.run(set_location_once(rsd, 30.0, 120.0))
        asyncio.run(clear_location(None, serial="UDID-2"))
        assert seen_args == [(rsd, None), (None, "UDID-2")]
        assert sim.calls == [("set", (30.0, 120.0)), ("clear", ())]


class TestLoadGpxPoints:
    def test_parses_trkpt_with_utf8_and_z_time(self, tmp_path: Path) -> None:
        gpx = tmp_path / "route.gpx"
        gpx.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<gpx xmlns="http://www.topografix.com/GPX/1/1" version="1.1">\n'
            "  <trk><name>西湖断桥测试路线</name><trkseg>\n"
            '    <trkpt lat="30.259150" lon="120.151450">'
            "<time>2026-09-30T10:00:00Z</time></trkpt>\n"
            '    <trkpt lat="30.260150" lon="120.152450"></trkpt>\n'
            "  </trkseg></trk>\n"
            "</gpx>\n",
            encoding="utf-8",
        )
        pts = load_gpx_points(gpx)
        assert len(pts) == 2
        assert pts[0].latitude == pytest.approx(30.25915)
        assert pts[0].time == datetime(2026, 9, 30, 10, 0, 0, tzinfo=timezone.utc)
        assert pts[1].time is None

    def test_falls_back_to_rtept(self, tmp_path: Path) -> None:
        gpx = tmp_path / "rte.gpx"
        gpx.write_text(
            "<gpx><rte>"
            '<rtept lat="31.23" lon="121.47"/>'
            '<rtept lat="31.24" lon="121.48"/>'
            "</rte></gpx>",
            encoding="utf-8",
        )
        pts = load_gpx_points(gpx)
        assert [(p.latitude, p.longitude) for p in pts] == [(31.23, 121.47), (31.24, 121.48)]

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(TunnelError, match="不存在"):
            load_gpx_points(tmp_path / "missing.gpx")

    def test_empty_points_raises(self, tmp_path: Path) -> None:
        gpx = tmp_path / "empty.gpx"
        gpx.write_text("<gpx><trk><trkseg/></trk></gpx>", encoding="utf-8")
        with pytest.raises(TunnelError, match="未找到有效"):
            load_gpx_points(gpx)

    def test_invalid_xml_or_coords_raises(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.gpx"
        bad.write_text("<gpx><broken", encoding="utf-8")
        with pytest.raises(TunnelError, match="解析失败"):
            load_gpx_points(bad)

        oob = tmp_path / "oob.gpx"
        oob.write_text(
            '<gpx><trk><trkseg><trkpt lat="120.15" lon="30.25"/></trkseg></trk></gpx>',
            encoding="utf-8",
        )
        with pytest.raises(TunnelError, match="坐标无效"):
            load_gpx_points(oob)


class TestPlayGpx:
    def test_converts_gcj02_and_holds_last_point(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sim, _ = _patch_location_service(monkeypatch)
        gpx = tmp_path / "gcj.gpx"
        gpx.write_text(
            "<gpx><trk><trkseg>"
            '<trkpt lat="30.259150" lon="120.151450"/>'
            '<trkpt lat="30.260150" lon="120.152450"/>'
            "</trkseg></trk></gpx>",
            encoding="utf-8",
        )
        stop = asyncio.Event()

        progress: list[tuple[int, int, float, float]] = []

        async def runner() -> None:
            task = asyncio.create_task(
                play_gpx(
                    None,
                    gpx,
                    disable_sleep=True,
                    stop=stop,
                    source="gcj02",
                    on_progress=lambda i, n, lat, lng: progress.append((i, n, lat, lng)),
                )
            )
            while len(sim.calls) < 2:
                await asyncio.sleep(0.01)
            assert not task.done()
            stop.set()
            await task

        asyncio.run(runner())
        exp0 = gcj02_to_wgs84(30.25915, 120.15145)
        exp1 = gcj02_to_wgs84(30.26015, 120.15245)
        assert sim.calls[0][1] == pytest.approx(exp0)
        assert sim.calls[1][1] == pytest.approx(exp1)
        assert sim.calls[2] == ("clear", ())
        assert [(p[0], p[1]) for p in progress] == [(1, 2), (2, 2)]

    def test_play_raises_tunnel_error_on_disconnect_during_sleep(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        disc = asyncio.Event()

        async def wait_disc() -> None:
            await disc.wait()

        _patch_location_service(monkeypatch, wait_disconnected=wait_disc)
        gpx = tmp_path / "slow.gpx"
        gpx.write_text(
            "<gpx><trk><trkseg>"
            '<trkpt lat="30.0" lon="120.0"><time>2026-09-30T10:00:00Z</time></trkpt>'
            '<trkpt lat="30.1" lon="120.1"><time>2026-09-30T11:00:00Z</time></trkpt>'
            "</trkseg></trk></gpx>",
            encoding="utf-8",
        )
        with pytest.raises(TunnelError, match="断开"):
            asyncio.run(play_gpx(None, gpx, on_ready=disc.set))

    def test_stop_interrupts_long_sleep_promptly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sim, _ = _patch_location_service(monkeypatch)
        gpx = tmp_path / "slow.gpx"
        gpx.write_text(
            "<gpx><trk><trkseg>"
            '<trkpt lat="30.0" lon="120.0"><time>2026-09-30T10:00:00Z</time></trkpt>'
            '<trkpt lat="30.1" lon="120.1"><time>2026-09-30T11:00:00Z</time></trkpt>'
            "</trkseg></trk></gpx>",
            encoding="utf-8",
        )
        stop = asyncio.Event()
        ready_hits: list[str] = []

        async def runner() -> None:
            await asyncio.wait_for(
                play_gpx(
                    None,
                    gpx,
                    stop=stop,
                    on_ready=lambda: (ready_hits.append("ok"), stop.set()),
                ),
                timeout=1.0,
            )

        asyncio.run(runner())
        assert ready_hits == ["ok"]
        assert [c[0] for c in sim.calls] == ["set", "clear"]

    def test_randomness_validation_and_non_negative_delay(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sim, _ = _patch_location_service(monkeypatch)
        gpx = tmp_path / "timed.gpx"
        gpx.write_text(
            "<gpx><trk><trkseg>"
            '<trkpt lat="30.0" lon="120.0"><time>2026-09-30T10:00:00Z</time></trkpt>'
            '<trkpt lat="30.1" lon="120.1"><time>2026-09-30T10:00:01Z</time></trkpt>'
            "</trkseg></trk></gpx>",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="负数"):
            asyncio.run(play_gpx(None, gpx, randomness=-1.0))

        monkeypatch.setattr(location.random, "uniform", lambda a, _b: a)
        stop = asyncio.Event()

        async def runner() -> None:
            task = asyncio.create_task(play_gpx(None, gpx, randomness=5.0, stop=stop))
            while len(sim.calls) < 2:
                await asyncio.sleep(0.01)
            stop.set()
            await task

        asyncio.run(runner())
        assert [c[0] for c in sim.calls] == ["set", "set", "clear"]


class TestMountDdi:
    def _patch_mount(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        exc: Exception | None = None,
    ) -> list[tuple[object, str | None]]:
        class FakeAlreadyMountedError(Exception):
            pass

        calls: list[tuple[object, str | None]] = []

        @contextlib.asynccontextmanager
        async def fake_rsd(rsd: RsdAddress | None, serial: str | None = None):
            calls.append(("rsd", serial))
            yield object()

        async def fake_auto_mount(service: object) -> None:
            calls.append((service, None))
            if exc is not None:
                if exc.__class__.__name__ == "AlreadyMountedMarker":
                    raise FakeAlreadyMountedError()
                raise exc

        monkeypatch.setattr(location, "_rsd_session", fake_rsd)
        monkeypatch.setitem(
            sys.modules,
            "pymobiledevice3.exceptions",
            SimpleNamespace(AlreadyMountedError=FakeAlreadyMountedError),
        )
        monkeypatch.setitem(
            sys.modules,
            "pymobiledevice3.services.mobile_image_mounter",
            SimpleNamespace(auto_mount=fake_auto_mount),
        )
        return calls

    def test_mount_success_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._patch_mount(monkeypatch)
        assert asyncio.run(mount_ddi(None, serial="UDID-X")) is True
        assert calls[0] == ("rsd", "UDID-X")

    def test_mount_already_mounted_returns_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class AlreadyMountedMarker(Exception):
            pass

        self._patch_mount(monkeypatch, exc=AlreadyMountedMarker())
        assert asyncio.run(mount_ddi(None)) is False

    def test_mount_failure_raises_tunnel_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_mount(monkeypatch, exc=RuntimeError("network unreachable"))
        with pytest.raises(TunnelError, match="挂载开发者镜像失败"):
            asyncio.run(mount_ddi(None))
